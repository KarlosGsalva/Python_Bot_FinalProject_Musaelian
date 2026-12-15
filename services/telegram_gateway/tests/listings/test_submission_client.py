"""Strict authenticated submission requests and Marketplace interoperability."""

import json
from contextlib import AbstractAsyncContextManager
from dataclasses import replace
from pathlib import Path
from runpy import run_path
from typing import Any, cast
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi import FastAPI

from telegram_gateway.identity.contract import GatewayContractError
from telegram_gateway.identity.contract import GatewayContractErrorCode as Code
from telegram_gateway.identity.contract import GatewayTelegramActor as Actor
from telegram_gateway.identity.infrastructure.settings import MarketplaceClientSettings
from telegram_gateway.listings import draft_contract as dto
from telegram_gateway.listings.infrastructure.submission_client import (
    HttpListingSubmissionGatewayClient,
)
from telegram_gateway.logging import (
    CorrelationIdFilter,
    active_correlation_id,
    bind_correlation_id,
    reset_correlation_id,
)

pytestmark = pytest.mark.anyio
ACTOR = Actor(42, "owner")
LISTING, OWNER, SUBMISSION, CITY = (UUID(int=n) for n in range(1, 5))
TRACE = "gateway-submit.42"
CORRELATION = "X-Correlation-Id"
SETTINGS = MarketplaceClientSettings("https://submission.test", "test-token", 2)
PRIVATE = "private response 55.987654 42.123456"


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def success() -> dict[str, Any]:
    stamp = "2026-12-15T10:00:00Z"
    shared = {
        "listing_id": str(LISTING),
        "owner_user_id": str(OWNER),
        "content_version": 1,
    }
    return {
        "listing": shared
        | {
            "status": "PENDING_MODERATION",
            "approved_content_version": None,
            "is_active": False,
            "is_restricted": False,
            "is_public_eligible": False,
            "active_submission_id": str(SUBMISSION),
            "updated_at": stamp,
        },
        "submission": shared
        | {
            "submission_id": str(SUBMISSION),
            "status": "PENDING",
            "is_public": False,
            "submitted_at": stamp,
            "content": {
                "title": "Camera",
                "description": "Camera and lens",
                "rental_terms": "Pickup at noon",
                "category": "PHOTO_VIDEO",
                "price": {"amount": "5.00", "currency": "EUR", "period_unit": "DAY"},
                "location": {"city_id": str(CITY), "has_coordinates": True},
                "contact_preferences": {
                    "mode": "IN_BOT_ONLY",
                    "share_telegram_username": False,
                    "share_phone": False,
                    "share_email": False,
                },
                "photos": ["photo-1"],
            },
        },
    }


def error_body(code: Code, trace: object = TRACE) -> dict[str, Any]:
    return {"error": {"code": code.value, "message": PRIVATE, "correlation_id": trace}}


def assert_failure(error: GatewayContractError, code: Code, trace: str = TRACE) -> None:
    assert error.code is code
    assert error.correlation_id == trace
    assert error.args == (code.value,)
    assert error.__cause__ is error.__context__ is None


async def assert_response_failure(
    response: httpx.Response, code: Code = Code.INVALID_RESPONSE
) -> None:
    async with HttpListingSubmissionGatewayClient(
        SETTINGS, transport=httpx.MockTransport(lambda _: response)
    ) as client:
        with pytest.raises(GatewayContractError) as caught:
            await client.submit_draft(ACTOR, LISTING, correlation_id=TRACE)
    assert_failure(caught.value, code)


@pytest.mark.parametrize("username", ["owner", None])
@pytest.mark.parametrize("trace", [TRACE, None, "unsafe/path"])
async def test_exact_submission_request(
    username: str | None, trace: str | None
) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert (
            request.url.raw_path == f"/api/v1/listings/{LISTING}/submissions".encode()
        )
        assert request.headers["Authorization"] == f"Bearer {SETTINGS.service_token}"
        assert request.headers["Accept"] == "application/json"
        assert request.headers["X-Actor-Telegram-User-Id"] == "42"
        assert request.headers.get("X-Actor-Telegram-Username") == username
        actual = request.headers[CORRELATION]
        if trace == TRACE:
            assert actual == TRACE
        else:
            assert UUID(actual).version == 4
        assert request.content in (b"", b"{}")
        return httpx.Response(201, json=success(), headers={CORRELATION: actual})

    async with HttpListingSubmissionGatewayClient(
        SETTINGS, transport=httpx.MockTransport(respond)
    ) as client:
        status = await client.submit_draft(
            Actor(42, username), LISTING, correlation_id=trace
        )
    assert status == dto.GatewaySubmissionStatus(
        LISTING, dto.GatewaySubmissionState.PENDING_MODERATION, is_public=False
    )


@pytest.mark.parametrize(
    "invalid", ["other", "missing", "value", "normalized", "id", "forged_id"]
)
async def test_invalid_inputs_never_reach_transport(invalid: str) -> None:
    actor: object = Actor(42, "owner")
    key: object = LISTING
    match invalid:
        case "other":
            actor = object()
        case "missing":
            actor = object.__new__(Actor)
        case "value":
            object.__setattr__(actor, "telegram_user_id", 0)
        case "normalized":
            object.__setattr__(actor, "telegram_username", " @owner ")
        case "id":
            key = str(LISTING)
        case "forged_id":
            key = object.__new__(UUID)

    respond = AsyncMock(side_effect=AssertionError("unexpected HTTP call"))
    async with HttpListingSubmissionGatewayClient(
        SETTINGS, transport=httpx.MockTransport(respond)
    ) as client:
        with pytest.raises(GatewayContractError) as caught:
            await client.submit_draft(
                cast(Actor, actor), cast(UUID, key), correlation_id=TRACE
            )
    assert_failure(
        caught.value, Code.VALIDATION_ERROR if "id" in invalid else Code.ACTOR_MISMATCH
    )
    respond.assert_not_awaited()


@pytest.mark.parametrize(
    "status,code",
    [
        (400, Code.VALIDATION_ERROR),
        (422, Code.VALIDATION_ERROR),
        (401, Code.UNAUTHORIZED_SERVICE),
        (403, Code.FORBIDDEN),
        (403, Code.LEGAL_RECORDS_REQUIRED),
        (403, Code.ACTOR_MISMATCH),
        (404, Code.NOT_FOUND),
        (404, Code.UNREGISTERED),
        (409, Code.CONFLICT),
        (429, Code.RATE_LIMITED),
        (500, Code.UNAVAILABLE),
        (503, Code.UNAVAILABLE),
    ],
)
async def test_error_status_mapping(status: int, code: Code) -> None:
    await assert_response_failure(
        httpx.Response(status, json=error_body(code), headers={CORRELATION: TRACE}),
        code,
    )


@pytest.mark.parametrize(
    "status,code",
    [
        (200, Code.CONFLICT),
        (500, Code.FORBIDDEN),
        (409, Code.DUPLICATE_REGISTRATION),
        (418, Code.UNAVAILABLE),
    ],
)
async def test_unexpected_error_status_or_code(status: int, code: Code) -> None:
    await assert_response_failure(
        httpx.Response(status, json=error_body(code), headers={CORRELATION: TRACE}),
    )


@pytest.mark.parametrize(
    "header,body_trace",
    [
        (None, TRACE),
        ("unsafe/path", TRACE),
        (TRACE, "other-trace"),
        (TRACE, None),
        (TRACE, "bad/trace"),
    ],
)
async def test_error_requires_valid_matching_correlations(
    header: str | None, body_trace: object
) -> None:
    response = httpx.Response(
        409,
        json=error_body(Code.CONFLICT, body_trace),
        headers={CORRELATION: header} if header else {},
    )
    await assert_response_failure(response)


@pytest.mark.parametrize(
    "field,value",
    [
        ("code", None),
        ("code", "UNKNOWN"),
        ("message", 1),
        ("message", ""),
        ("internal_note", PRIVATE),
    ],
)
async def test_malformed_error_envelope(field: str, value: object) -> None:
    body = error_body(Code.CONFLICT)
    body["error"][field] = value
    await assert_response_failure(
        httpx.Response(409, json=body, headers={CORRELATION: TRACE})
    )


@pytest.mark.parametrize(
    "status,media,raw",
    [
        (200, "application/json", json.dumps(success())),
        (201, "text/plain", json.dumps(success())),
        (201, "application/json", PRIVATE),
        (201, "application/json", '{"listing":1,"listing":2,"submission":null}'),
        (201, "application/json", '{"listing":{"x":1,"x":2},"submission":null}'),
        (201, "application/json", '{"listing":NaN,"submission":null}'),
        (201, "application/json", '{"listing":Infinity,"submission":null}'),
        (201, "application/json", "[" * 1500 + "0" + "]" * 1500),
        (201, "application/json", "[]"),
        (409, "application/json", '{"error":{},"error":{}}'),
    ],
)
async def test_strict_json(status: int, media: str, raw: str) -> None:
    await assert_response_failure(
        httpx.Response(
            status, content=raw, headers={"Content-Type": media, CORRELATION: TRACE}
        ),
    )


REMOVE = object()


@pytest.mark.parametrize(
    "path,value",
    [
        ("latitude", PRIVATE),
        ("submission.content.location.latitude", PRIVATE),
        ("submission.content.location.longitude", PRIVATE),
        ("submission.internal_note", PRIVATE),
        ("listing.listing_id", str(OWNER)),
        ("submission.listing_id", str(OWNER)),
        ("submission.owner_user_id", str(CITY)),
        ("submission.content_version", 2),
        ("listing.approved_content_version", 1),
        ("listing.is_active", True),
        ("listing.is_public_eligible", True),
        ("submission.is_public", True),
        ("listing.active_submission_id", None),
        ("listing.active_submission_id", REMOVE),
        ("listing.active_submission_id", str(OWNER)),
        ("listing.status", "DRAFT"),
        ("submission.status", "APPROVED"),
        ("listing.is_restricted", 0),
        ("submission.content.description", []),
        ("submission.content.price.amount", "7,00"),
        ("submission.submitted_at", "2026-12-15T10:00:00+02:00"),
    ],
)
async def test_success_invariants(path: str, value: object) -> None:
    body = success()
    node = body
    *parents, field = path.split(".")
    for parent in parents:
        node = node[parent]
    if value is REMOVE:
        node.pop(field)
    else:
        node[field] = value
    await assert_response_failure(
        httpx.Response(201, json=body, headers={CORRELATION: TRACE})
    )


@pytest.mark.parametrize("failure", ["timeout", "body", "redirect", "invalid_url"])
async def test_failures_are_sanitized_and_never_replayed(
    failure: str, caplog: pytest.LogCaptureFixture
) -> None:
    attempts = []

    def respond(request: httpx.Request) -> httpx.Response:
        attempts.append(request)
        if failure == "timeout":
            raise httpx.ReadTimeout(PRIVATE, request=request)
        if failure == "invalid_url":
            raise httpx.InvalidURL(PRIVATE)
        if failure == "redirect":
            return httpx.Response(
                307, headers={"Location": "https://[malformed", CORRELATION: TRACE}
            )
        return httpx.Response(
            201, content=PRIVATE, headers={"Content-Type": "application/json"}
        )

    trace_filter = CorrelationIdFilter()
    caplog.handler.addFilter(trace_filter)
    outer = bind_correlation_id("outer-trace")
    try:
        async with HttpListingSubmissionGatewayClient(
            SETTINGS, transport=httpx.MockTransport(respond)
        ) as client:
            with pytest.raises(GatewayContractError) as caught:
                await client.submit_draft(ACTOR, LISTING, correlation_id=TRACE)
        assert active_correlation_id() == "outer-trace"
    finally:
        reset_correlation_id(outer)
        caplog.handler.removeFilter(trace_filter)
    assert len(attempts) == 1
    code = (
        Code.UNAVAILABLE
        if failure in ("timeout", "invalid_url")
        else Code.INVALID_RESPONSE
    )
    assert_failure(caught.value, code)
    [record] = [
        record
        for record in caplog.records
        if record.name.startswith("telegram_gateway.")
    ]
    assert f"operation=submit_listing error_code={code.value}" in record.getMessage()
    assert record.exc_info is None
    assert vars(record)["correlation_id"] == TRACE
    if failure == "timeout":
        assert "failure_type=ReadTimeout" in record.getMessage()
    for secret in (
        PRIVATE,
        SETTINGS.base_url,
        SETTINGS.service_token,
        str(attempts[0].url),
    ):
        assert secret not in caplog.text
        assert secret not in repr(caught.value)


async def test_default_transport_disables_retries_and_closes() -> None:
    original = httpx.AsyncHTTPTransport
    transport = original(retries=0)
    with (
        patch.object(httpx, "AsyncHTTPTransport", return_value=transport) as factory,
        patch.object(transport, "aclose", wraps=transport.aclose) as close,
    ):
        client = HttpListingSubmissionGatewayClient(SETTINGS)
        factory.assert_called_once_with(retries=0)
        await client.aclose()
        close.assert_awaited_once_with()


class RecordingTransport(httpx.ASGITransport):
    def __init__(self, app: FastAPI, *, lose_submission_response: bool = False) -> None:
        super().__init__(app=app)
        self.lose_submission_response = lose_submission_response
        self.requests: list[tuple[str, str, str, int]] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        response = await super().handle_async_request(request)
        trace = request.headers[CORRELATION]
        assert response.headers[CORRELATION] == trace
        self.requests.append(
            (request.method, request.url.path, trace, response.status_code)
        )
        if self.lose_submission_response and request.method == "POST":
            assert response.status_code == 201
            await response.aclose()
            raise httpx.ReadTimeout("Response lost after commit", request=request)
        return response


async def marketplace_submission(case: str) -> tuple[Any, Any, FastAPI]:
    tests = Path(__file__).parents[3] / "marketplace/tests"
    fixtures = run_path(str(tests / "http/test_moderation_http.py"))
    drafts = run_path(str(tests / "http/test_drafts_http.py"))
    scenario = fixtures["Scenario"]()
    listing = scenario.add_draft()
    key, now = listing.listing_id, fixtures["NOW"]
    if case == "incomplete":
        scenario.store.listings[key] = replace(
            listing, draft=replace(listing.draft, price=None)
        )
    elif case == "pending":
        scenario.store.add(
            *listing.submit(
                submission_id=fixtures["SubmissionId"](uuid4()), submitted_at=now
            )
        )
    elif case == "limited":
        for _ in range(10):
            await scenario.rate_store.consume(
                key=f"marketplace:rl:listing_submit:{scenario.owner}",
                max_requests=10,
                window_seconds=3600,
            )

    def draft_uow() -> AbstractAsyncContextManager[object]:
        current_drafts = {
            listing_id: record.draft
            for listing_id, record in scenario.store.listings.items()
            if record.status is fixtures["ListingStatus"].DRAFT
        }
        return drafts["memory_listings"](
            scenario.identity_uow(), drafts["memory_catalog"](()), current_drafts
        )

    limiter = fixtures["PreventiveRateLimitService"](scenario.rate_store)
    app = fixtures["create_app"](
        settings=fixtures["MarketplaceHttpSettings"](
            fixtures["TOKEN"], fixtures["VERSIONS"]
        ),
        identity_service=fixtures["IdentityService"](
            scenario.identity_uow,
            user_id_factory=lambda: fixtures["UserId"](uuid4()),
            clock=lambda: now,
            rate_limiter=limiter,
        ),
        uow_factory=scenario.identity_uow,
        readiness_check=AsyncMock(),
        listing_uow_factory=draft_uow,
        submission_service=fixtures["ListingSubmissionService"](
            scenario.submission_uow,
            clock=lambda: now,
            submission_id_factory=lambda: fixtures["SubmissionId"](uuid4()),
            rate_limiter=limiter,
        ),
    )
    return fixtures, scenario, app


@pytest.mark.parametrize(
    "case,status,code",
    [
        ("incomplete", 400, Code.VALIDATION_ERROR),
        ("pending", 409, Code.CONFLICT),
        ("limited", 429, Code.RATE_LIMITED),
    ],
)
async def test_real_marketplace_denials(case: str, status: int, code: Code) -> None:
    fixtures, scenario, app = await marketplace_submission(case)
    before = scenario.store.submissions.copy()
    listing_id = fixtures["LISTING"].value
    transport = RecordingTransport(app)
    settings = replace(SETTINGS, service_token=fixtures["TOKEN"])
    async with HttpListingSubmissionGatewayClient(
        settings, transport=transport
    ) as client:
        with pytest.raises(GatewayContractError) as caught:
            await client.submit_draft(ACTOR, listing_id, correlation_id=TRACE)
    assert_failure(caught.value, code)
    assert transport.requests == [
        ("POST", fixtures["submission_path"](), TRACE, status)
    ]
    assert scenario.store.submissions == before
    assert scenario.store.commits == scenario.store.writes == 0
