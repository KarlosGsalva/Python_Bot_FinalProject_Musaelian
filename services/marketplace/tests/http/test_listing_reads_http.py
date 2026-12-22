"""LST-18b authenticated HTTP contracts and route composition."""

from collections.abc import AsyncIterator, Callable
from pathlib import Path
from runpy import run_path
from types import MethodType
from unittest.mock import AsyncMock, Mock, create_autospec
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi import FastAPI
from fastapi.routing import APIRoute

from marketplace.http.app import create_app, create_runtime_app
from marketplace.http.lifecycle_schemas import EditableListingResponse
from marketplace.http.listing_reads import ListingReadEndpoints
from marketplace.http.settings import MarketplaceHttpSettings
from marketplace.identity.application.ports import (
    AuthorizationDeniedError,
    IdentityUnitOfWork,
    UnregisteredUserError,
)
from marketplace.identity.application.service import IdentityService
from marketplace.identity.domain.values import UserId
from marketplace.listings.application.drafts import ListingDraftService
from marketplace.listings.application.moderation import ListingModerationService
from marketplace.listings.application.ports import (
    ListingDraftUnitOfWork,
    ListingNotFoundError,
)
from marketplace.listings.application.read_ports import OwnerListingPage
from marketplace.listings.application.reads import ListingReadService
from marketplace.listings.domain.eligibility import ListingStatus

CORE = run_path(str(Path(__file__).parents[1] / "listings/test_listing_reads.py"))
TOKEN = "fixture-lst18b-http-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
ACTOR = "X-Actor-Telegram-User-Id"
TRACE = "X-Correlation-Id"
BASE = "/api/v1/listings"
ADMIN = "/api/v1/moderation/listings"
LISTING = str(CORE["LISTING"].value)
MISSING = str(UUID(int=999))
ROUTES = (BASE, f"{BASE}/{LISTING}", f"{ADMIN}/{LISTING}")
ADMIN_KEYS = {
    "listing_id",
    "owner_user_id",
    "status",
    "content_version",
    "approved_content_version",
    "is_active",
    "is_restricted",
    "is_public_eligible",
    "active_submission_id",
    "updated_at",
}
SUMMARY_KEYS = ADMIN_KEYS | {
    "title",
    "is_ready_for_submission",
    "created_at",
}
HEADERS = {**AUTH, ACTOR: str(CORE["OWNER"].telegram_user_id.value), TRACE: "-"}

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def reads() -> Mock:
    return create_autospec(ListingReadService, instance=True, spec_set=True)


def http_app(
    service: ListingReadService,
    *,
    listing_draft_service: ListingDraftService | None = None,
    listing_uow_factory: Callable[[], ListingDraftUnitOfWork] | None = None,
    moderation_service: ListingModerationService | None = None,
) -> FastAPI:
    def identity_uow() -> IdentityUnitOfWork:
        return create_autospec(IdentityUnitOfWork, instance=True)

    return create_app(
        settings=MarketplaceHttpSettings(TOKEN, CORE["VERSIONS"]),
        identity_service=IdentityService(
            identity_uow,
            user_id_factory=lambda: UserId(uuid4()),
            clock=lambda: CORE["NOW"],
        ),
        uow_factory=identity_uow,
        readiness_check=AsyncMock(),
        listing_read_service=service,
        listing_draft_service=listing_draft_service,
        listing_uow_factory=listing_uow_factory,
        moderation_service=moderation_service,
    )


@pytest.fixture
async def client(reads: Mock) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=http_app(reads)), base_url="http://test"
    ) as client:
        yield client


def assert_error(response: httpx.Response, status: int, code: str) -> None:
    assert response.status_code == status, response.text
    assert response.json()["error"]["code"] == code
    assert response.json()["error"]["correlation_id"] == response.headers[TRACE]


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize(
    ("headers", "status", "code"),
    [
        ({}, 401, "UNAUTHORIZED_SERVICE"),
        (AUTH, 400, "VALIDATION_ERROR"),
        ({**AUTH, ACTOR: "invalid"}, 400, "VALIDATION_ERROR"),
    ],
)
async def test_authentication_boundary(
    client: httpx.AsyncClient,
    reads: Mock,
    route: str,
    headers: dict[str, str],
    status: int,
    code: str,
) -> None:
    assert_error(await client.get(route, headers=headers), status, code)
    assert reads.mock_calls == []


@pytest.mark.parametrize("prefix", [BASE, ADMIN])
async def test_detail_rejects_malformed_id(
    client: httpx.AsyncClient, reads: Mock, prefix: str
) -> None:
    response = await client.get(f"{prefix}/invalid", headers=HEADERS)
    assert_error(response, 400, "VALIDATION_ERROR")
    assert reads.mock_calls == []


@pytest.mark.parametrize(
    "query",
    [
        "x=1",
        "status=DRAFT&status=REJECTED",
        "limit=1&limit=2",
        "offset=0&offset=0",
        "status=draft",
        "status=UNKNOWN",
        "status=",
        "limit=-1",
        "limit=0",
        "limit=51",
        "limit=1.5",
        "limit=abc",
        "limit=01",
        "limit=%2B1",
        "limit=%201",
        "limit=١",
        "offset=-1",
        "offset=0.1",
        "offset=9223372036854775808",
        "offset=" + "9" * 5000,
    ],
)
async def test_invalid_queries_fail_before_service(
    client: httpx.AsyncClient, reads: Mock, query: str
) -> None:
    response = await client.get(f"{BASE}?{query}", headers=HEADERS)
    assert_error(response, 400, "VALIDATION_ERROR")
    reads.list_own_listings.assert_not_awaited()


async def test_owner_collection_contract(
    client: httpx.AsyncClient, reads: Mock
) -> None:
    item = CORE["summary"]()
    load = reads.list_own_listings
    load.return_value = OwnerListingPage((item,), False, 20, 0)
    response = await client.get(BASE, headers=HEADERS)
    assert response.status_code == 200 and response.headers[TRACE] == "-"
    assert response.json().keys() == {"listings", "has_more", "limit", "offset"}
    (listing,) = response.json()["listings"]
    assert listing.keys() == SUMMARY_KEYS
    assert listing.keys().isdisjoint(
        {"category", "price", "city_id", "location", "photos"}
    )
    assert listing["is_public_eligible"] is True
    load.assert_awaited_once_with(
        actor=CORE["OWNER"],
        required_versions=CORE["VERSIONS"],
        status=None,
        limit=20,
        offset=0,
    )
    load.return_value = OwnerListingPage((item,), True, 1, 5)
    response = await client.get(
        BASE, params={"status": "APPROVED", "limit": 1, "offset": 5}, headers=HEADERS
    )
    assert response.json()["has_more"] is True
    assert load.await_args.kwargs["status"] is ListingStatus.APPROVED
    assert (load.await_args.kwargs["limit"], load.await_args.kwargs["offset"]) == (1, 5)
    last = 2**63 - 1
    load.return_value = OwnerListingPage((), False, 20, last)
    response = await client.get(BASE, params={"offset": last}, headers=HEADERS)
    assert response.json() == {
        "listings": [],
        "has_more": False,
        "limit": 20,
        "offset": last,
    }


@pytest.mark.parametrize("status", ListingStatus)
async def test_detail_response_projections(
    client: httpx.AsyncClient, reads: Mock, status: ListingStatus
) -> None:
    listing = CORE["source_listing"](status)
    reads.get_own_listing.return_value = listing
    reads.get_admin_listing_state.return_value = CORE["state"](status)
    detail = await client.get(f"{BASE}/{LISTING}", headers=HEADERS)
    assert detail.status_code == 200
    assert detail.json() == EditableListingResponse.from_listing(listing).model_dump(
        mode="json"
    )
    assert detail.json()["location"] == {
        "city_id": str(CORE["FIXTURES"]["CITY"].value),
        "has_coordinates": True,
    }
    admin = await client.get(f"{ADMIN}/{LISTING}", headers=HEADERS)
    assert admin.status_code == 200 and admin.json().keys() == ADMIN_KEYS
    assert admin.json() == {key: detail.json()[key] for key in ADMIN_KEYS}


@pytest.mark.parametrize(
    ("route", "operation", "error", "status", "code"),
    [
        (BASE, "get_own_listing", ListingNotFoundError, 404, "NOT_FOUND"),
        (ADMIN, "get_admin_listing_state", AuthorizationDeniedError, 403, "FORBIDDEN"),
    ],
)
async def test_target_independent_errors(
    client: httpx.AsyncClient,
    reads: Mock,
    route: str,
    operation: str,
    error: type[Exception],
    status: int,
    code: str,
) -> None:
    getattr(reads, operation).side_effect = error("Internal diagnostic")
    first = await client.get(f"{route}/{LISTING}", headers=HEADERS)
    second = await client.get(f"{route}/{MISSING}", headers=HEADERS)
    assert_error(first, status, code)
    assert_error(second, status, code)
    assert (
        first.content == second.content
        and first.headers[TRACE] == second.headers[TRACE] == "-"
    )


@pytest.mark.parametrize("trace", [None, "invalid value", "-"])
@pytest.mark.parametrize(
    ("error", "status", "code"),
    [
        (ListingNotFoundError, 404, "NOT_FOUND"),
        (AuthorizationDeniedError, 403, "FORBIDDEN"),
        (UnregisteredUserError, 404, "UNREGISTERED"),
    ],
)
async def test_read_error_envelope(
    client: httpx.AsyncClient,
    reads: Mock,
    trace: str | None,
    error: type[Exception],
    status: int,
    code: str,
) -> None:
    reads.get_admin_listing_state.side_effect = error()
    headers = {**AUTH, ACTOR: HEADERS[ACTOR]}
    if trace is not None:
        headers[TRACE] = trace
    response = await client.get(f"{ADMIN}/{MISSING}", headers=headers)
    assert_error(response, status, code)
    if trace == "-":
        assert response.headers[TRACE] == trace
    else:
        assert UUID(response.headers[TRACE]).version == 4


async def test_static_routes_and_reserved_public_route(reads: Mock) -> None:
    draft = create_autospec(ListingDraftService, instance=True)
    draft.list_own_drafts.return_value = ()
    draft.get_own_draft.return_value = CORE["source_listing"]().draft
    moderation = create_autospec(ListingModerationService, instance=True)
    moderation.list_pending_queue.return_value = ()
    app = http_app(
        reads,
        listing_draft_service=draft,
        listing_uow_factory=lambda: create_autospec(
            ListingDraftUnitOfWork, instance=True
        ),
        moderation_service=moderation,
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        for path in (f"{BASE}/drafts", f"{BASE}/drafts/{LISTING}", f"{ADMIN}/queue"):
            response = await client.get(path, headers=HEADERS)
            assert response.status_code == 200, response.text
        assert (
            await client.get(f"/api/v1/discovery/listings/{LISTING}", headers=HEADERS)
        ).status_code == 404
    assert reads.mock_calls == []


async def test_runtime_registers_contract_routes() -> None:
    app = create_runtime_app(
        {
            "MARKETPLACE_GATEWAY_SERVICE_TOKEN": TOKEN,
            "MARKETPLACE_NOTIFICATION_SERVICE_TOKEN": f"{TOKEN}-ntf",
            "MARKETPLACE_REQUIRED_TERMS_VERSION": "terms",
            "MARKETPLACE_REQUIRED_PRIVACY_NOTICE_VERSION": "privacy",
            "MARKETPLACE_DATABASE_URL": "postgresql+psycopg://app:dummy@localhost/test",
            "MARKETPLACE_REDIS_URL": "redis://marketplace_rl:dummy@localhost/0",
        }
    )
    async with app.router.lifespan_context(app):
        get_routes = {
            route.path: route.endpoint
            for route in app.routes
            if isinstance(route, APIRoute) and "GET" in (route.methods or ())
        }
        assert {
            BASE,
            f"{BASE}/{{listing_id}}",
            f"{ADMIN}/{{listing_id}}",
            f"{BASE}/drafts",
            f"{ADMIN}/queue",
        } <= get_routes.keys()
        for path in (BASE, f"{BASE}/{{listing_id}}", f"{ADMIN}/{{listing_id}}"):
            endpoint = get_routes[path]
            assert isinstance(endpoint, MethodType)
            assert isinstance(endpoint.__self__, ListingReadEndpoints)
            assert isinstance(endpoint.__self__.service, ListingReadService)


async def test_logs_omit_credentials_and_private_content(
    client: httpx.AsyncClient, reads: Mock, caplog: pytest.LogCaptureFixture
) -> None:
    listing = CORE["source_listing"]()
    reads.get_own_listing.return_value = listing
    with caplog.at_level("INFO", logger="marketplace.http.access"):
        response = await client.get(f"{BASE}/{LISTING}", headers=HEADERS)
    assert response.status_code == 200
    assert "route=/api/v1/listings/{listing_id}" in caplog.text
    for private in (TOKEN, LISTING, listing.draft.description, "55.7558", "37.6173"):
        assert private not in caplog.text
