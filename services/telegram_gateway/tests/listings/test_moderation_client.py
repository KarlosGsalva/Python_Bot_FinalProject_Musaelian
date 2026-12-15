"""Authenticated listing moderation HTTP adapter tests."""

import json
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from runpy import run_path
from typing import Any, cast
from uuid import UUID, uuid4

import httpx
import pytest

from telegram_gateway.identity.contract import GatewayContractError
from telegram_gateway.identity.contract import GatewayContractErrorCode as Code
from telegram_gateway.identity.contract import GatewayTelegramActor as Actor
from telegram_gateway.identity.infrastructure.settings import MarketplaceClientSettings
from telegram_gateway.listings import moderation_contract as dto
from telegram_gateway.listings.application.moderation import (
    ListingModerationInteractionService,
)
from telegram_gateway.listings.domain import moderation_navigation as nav
from telegram_gateway.listings.infrastructure.moderation_client import (
    HttpListingModerationGatewayClient,
)
from telegram_gateway.logging import (
    active_correlation_id,
    bind_correlation_id,
    reset_correlation_id,
)

pytestmark = pytest.mark.anyio
SETTINGS = MarketplaceClientSettings(
    "https://moderation.test", "fake-moderation-token", 2
)
ACTOR = Actor(42, "moderator")
BASE = "/api/v1/moderation/listings"
TRACE_HEADER = "X-Correlation-Id"
TRACE = "moderation.42"
SUBMISSION = UUID("a2700ced-6308-492e-991b-a65be9989a21")
LISTING, OWNER, CITY, MODERATOR, DECISION = (UUID(int=n) for n in range(1, 6))
STAMP = "2026-12-15T10:00:00Z"
NOTE = "internal-note-secret"
REASON = "Clarify the condition."
PRICE = "9999999999999999.99"
Approve = dto.GatewayApproveSubmissionRequest
Reject = dto.GatewayRejectSubmissionRequest
Reason = dto.GatewayRejectionReasonCode
Outcome = dto.GatewayModerationOutcome
DecisionTarget = (
    HttpListingModerationGatewayClient | ListingModerationInteractionService
)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def submission(status: str = "PENDING") -> dict[str, Any]:
    return {
        "submission_id": str(SUBMISSION),
        "listing_id": str(LISTING),
        "owner_user_id": str(OWNER),
        "content_version": 2,
        "status": status,
        "is_public": False,
        "submitted_at": STAMP,
        "content": {
            "title": "Camera",
            "description": "Camera and lens",
            "rental_terms": "Pickup at noon",
            "category": "PHOTO_VIDEO",
            "price": {"amount": PRICE, "currency": "EUR", "period_unit": "DAY"},
            "location": {"city_id": str(CITY), "has_coordinates": True},
            "contact_preferences": {
                "mode": "IN_BOT_ONLY",
                "share_telegram_username": False,
                "share_phone": False,
                "share_email": False,
            },
            "photos": ["photo-1"],
        },
    }


def decision_body(command: str = "approve") -> dict[str, Any]:
    approved = command == "approve"
    outcome = "APPROVED" if approved else "REJECTED"
    return {
        "submission": submission(outcome),
        "listing": {
            "listing_id": str(LISTING),
            "owner_user_id": str(OWNER),
            "status": outcome,
            "content_version": 2,
            "approved_content_version": 2 if approved else None,
            "is_active": approved,
            "is_restricted": False,
            "is_public_eligible": approved,
            "active_submission_id": None,
            "updated_at": STAMP,
        },
        "decision": {
            "decision_id": str(DECISION),
            "submission_id": str(SUBMISSION),
            "listing_id": str(LISTING),
            "content_version": 2,
            "moderator_user_id": str(MODERATOR),
            "outcome": outcome,
            "reason_code": None if approved else "OTHER",
            "reason_text": None if approved else REASON,
            "decided_at": STAMP,
        },
    }


def queue_body() -> dict[str, Any]:
    return {"entries": [{"submission": submission(), "listing_is_restricted": False}]}


def error_body(code: str, correlation: object = TRACE) -> dict[str, Any]:
    return {
        "error": {
            "code": code,
            "message": "Provider diagnostic",
            "correlation_id": correlation,
        }
    }


def client_for(
    respond: Callable[[httpx.Request], httpx.Response],
) -> HttpListingModerationGatewayClient:
    return HttpListingModerationGatewayClient(
        SETTINGS, transport=httpx.MockTransport(respond)
    )


async def decide[
    T: (HttpListingModerationGatewayClient, ListingModerationInteractionService)
](
    target: T,
    command: str,
    note: str | None = NOTE,
) -> dto.GatewayModerationDecisionResult | nav.ModerationView:
    if command == "approve":
        return await target.approve_submission(
            ACTOR, Approve(SUBMISSION, note), correlation_id=TRACE
        )
    return await target.reject_submission(
        ACTOR, Reject(SUBMISSION, Reason.OTHER, REASON, note), correlation_id=TRACE
    )


def assert_error(error: GatewayContractError, code: Code, trace: str = TRACE) -> None:
    assert (error.code, error.correlation_id) == (code, trace)
    assert error.__cause__ is None
    assert error.__suppress_context__
    assert error.__context__ is None


def assert_headers(request: httpx.Request, actor: Actor, trace: str) -> None:
    assert request.url.host == "moderation.test"
    assert not request.url.query
    assert request.headers["Authorization"] == f"Bearer {SETTINGS.service_token}"
    assert request.headers["Accept"] == "application/json"
    assert request.headers["X-Actor-Telegram-User-Id"] == str(actor.telegram_user_id)
    assert request.headers.get("X-Actor-Telegram-Username") == actor.telegram_username
    assert request.headers[TRACE_HEADER] == trace
    assert request.extensions["timeout"] == dict.fromkeys(
        ("connect", "read", "write", "pool"), 2
    )


@pytest.mark.parametrize("trace", [TRACE, None, "unsafe\ntrace"])
async def test_queue_request_and_correlation_restoration(trace: str | None) -> None:
    actor = ACTOR if trace == TRACE else Actor(42)

    def respond(request: httpx.Request) -> httpx.Response:
        sent_trace = request.headers[TRACE_HEADER]
        if trace != TRACE:
            generated = UUID(sent_trace)
            assert generated.version == 4 and str(generated) == sent_trace
        assert_headers(request, actor, TRACE if trace == TRACE else sent_trace)
        assert (request.method, request.url.path, request.content) == (
            "GET",
            f"{BASE}/queue",
            b"",
        )
        return httpx.Response(200, json=queue_body())

    outer = bind_correlation_id("outer-trace")
    try:
        async with client_for(respond) as client:
            (entry,) = await client.list_queue(actor, correlation_id=trace)
        assert active_correlation_id() == "outer-trace"
    finally:
        reset_correlation_id(outer)
    assert dto.is_pending_queue_entry(entry)
    assert entry.submission.submission_id == SUBMISSION
    assert entry.submission.content.price.amount == PRICE
    assert entry.submission.submitted_at == datetime(2026, 12, 15, 10, tzinfo=UTC)
    assert entry.submission.submitted_at.tzinfo is UTC


@pytest.mark.parametrize("command", ["approve", "reject"])
@pytest.mark.parametrize("note", [None, NOTE])
async def test_decision_paths_headers_and_payloads(
    command: str, note: str | None
) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        assert_headers(request, ACTOR, TRACE)
        assert (request.method, request.url.path) == (
            "POST",
            f"{BASE}/submissions/{SUBMISSION}/{command}",
        )
        assert request.headers["Content-Type"] == "application/json"
        expected = (
            {}
            if command == "approve"
            else {"reason_code": "OTHER", "reason_text": REASON}
        )
        if note is not None:
            expected["internal_note"] = note
        assert json.loads(request.content) == expected
        return httpx.Response(200, json=decision_body(command))

    client = client_for(respond)
    try:
        result = await decide(client, command, note)
        assert isinstance(result, dto.GatewayModerationDecisionResult)
        assert result.decision.outcome is (
            Outcome.APPROVED if command == "approve" else Outcome.REJECTED
        )
    finally:
        await client.aclose()


def forge[T](value: T, field: str, invalid: object) -> T:
    object.__setattr__(value, field, invalid)
    return value


class ActorSubclass(Actor):
    pass


class ApproveSubclass(Approve):
    pass


class RejectSubclass(Reject):
    pass


@pytest.mark.parametrize(
    "actor",
    [
        object.__new__(Actor),
        forge(Actor(42), "telegram_user_id", True),
        forge(Actor(42), "telegram_username", " @moderator "),
        ActorSubclass(42),
    ],
)
async def test_revalidates_actors_before_network(actor: Actor) -> None:
    async with client_for(
        lambda _: pytest.fail("invalid actor reached transport")
    ) as client:
        with pytest.raises(GatewayContractError) as caught:
            await client.list_queue(actor, correlation_id=TRACE)
    assert_error(caught.value, Code.ACTOR_MISMATCH)


@pytest.mark.parametrize(
    ("command", "request_dto"),
    [
        ("approve", object.__new__(Approve)),
        ("approve", forge(Approve(SUBMISSION), "internal_note", 42)),
        ("approve", forge(Approve(SUBMISSION), "internal_note", " needs trimming ")),
        ("approve", forge(Approve(SUBMISSION), "submission_id", str(SUBMISSION))),
        ("approve", Approve(object.__new__(UUID))),
        ("approve", ApproveSubclass(SUBMISSION)),
        ("approve", Reject(SUBMISSION, Reason.OTHER, REASON)),
        ("reject", object.__new__(Reject)),
        (
            "reject",
            forge(Reject(SUBMISSION, Reason.OTHER, REASON), "internal_note", "\x00"),
        ),
        (
            "reject",
            forge(Reject(SUBMISSION, Reason.OTHER, REASON), "reason_code", "OTHER"),
        ),
        (
            "reject",
            forge(
                Reject(SUBMISSION, Reason.OTHER, REASON),
                "reason_code",
                object.__new__(Reason),
            ),
        ),
        (
            "reject",
            forge(
                Reject(SUBMISSION, Reason.OTHER, REASON),
                "reason_code",
                forge(object.__new__(Reason), "_value_", "OTHER"),
            ),
        ),
        ("reject", RejectSubclass(SUBMISSION, Reason.OTHER, REASON)),
        ("reject", Approve(SUBMISSION)),
    ],
    ids=[f"forged-{n}" for n in range(14)],
)
async def test_revalidates_decision_requests_before_network(
    command: str, request_dto: object
) -> None:
    async with client_for(
        lambda _: pytest.fail("invalid request reached transport")
    ) as client:
        with pytest.raises(GatewayContractError) as caught:
            if command == "approve":
                await client.approve_submission(
                    ACTOR, cast(Approve, request_dto), correlation_id=TRACE
                )
            else:
                await client.reject_submission(
                    ACTOR, cast(Reject, request_dto), correlation_id=TRACE
                )
    assert_error(caught.value, Code.VALIDATION_ERROR)


@pytest.mark.parametrize("status", [301, 302, 307])
async def test_discards_location_and_never_follows_redirects(status: int) -> None:
    attempts = []
    response = httpx.Response(status, headers={"Location": "https://[malformed-secret"})

    def respond(request: httpx.Request) -> httpx.Response:
        attempts.append(request)
        return response

    async with client_for(respond) as client:
        with pytest.raises(GatewayContractError) as caught:
            await decide(client, "approve")
    assert len(attempts) == 1
    assert "location" not in response.headers
    assert_error(caught.value, Code.INVALID_RESPONSE)


@pytest.mark.parametrize(
    ("status", "code"),
    [
        (400, Code.VALIDATION_ERROR),
        (422, Code.VALIDATION_ERROR),
        (401, Code.UNAUTHORIZED_SERVICE),
        (403, Code.FORBIDDEN),
        (403, Code.ACTOR_MISMATCH),
        (403, Code.LEGAL_RECORDS_REQUIRED),
        (404, Code.NOT_FOUND),
        (404, Code.UNREGISTERED),
        (409, Code.CONFLICT),
        (429, Code.RATE_LIMITED),
        (500, Code.UNAVAILABLE),
        (503, Code.UNAVAILABLE),
    ],
)
@pytest.mark.parametrize("header", [None, "-", "unsafe trace"])
async def test_compatible_errors_preserve_safe_correlation(
    status: int, code: Code, header: str | None
) -> None:
    correlation = "-" if header == "-" else "provider-trace"
    response = httpx.Response(
        status,
        json=error_body(code.value, correlation),
        headers={TRACE_HEADER: header} if header else {},
    )
    async with client_for(lambda _: response) as client:
        with pytest.raises(GatewayContractError) as caught:
            await client.list_queue(ACTOR, correlation_id=TRACE)
    assert_error(caught.value, code, correlation)


@pytest.mark.parametrize(
    ("status", "code"),
    [
        (201, "UNAVAILABLE"),
        (204, "UNAVAILABLE"),
        (405, "FORBIDDEN"),
        (418, "UNAVAILABLE"),
        (502, "UNAVAILABLE"),
        (504, "UNAVAILABLE"),
        (500, "FORBIDDEN"),
        (404, "RATE_LIMITED"),
        (403, "UNAVAILABLE"),
        (400, "CONFLICT"),
        (409, "DUPLICATE_REGISTRATION"),
        (503, "VALIDATION_ERROR"),
        (401, "FORBIDDEN"),
    ],
)
async def test_unexpected_statuses_and_incompatible_codes(
    status: int, code: str
) -> None:
    response = httpx.Response(
        status, json=error_body(code), headers={TRACE_HEADER: TRACE}
    )
    async with client_for(lambda _: response) as client:
        with pytest.raises(GatewayContractError) as caught:
            await client.list_queue(ACTOR, correlation_id="request-trace")
    assert_error(caught.value, Code.INVALID_RESPONSE)


@pytest.mark.parametrize("status", [200, 403, 500])
@pytest.mark.parametrize(
    ("content_type", "body"),
    [
        ("application/json", b"not-json"),
        ("text/plain", json.dumps(error_body("FORBIDDEN")).encode()),
        ("application/problem+json", json.dumps(error_body("FORBIDDEN")).encode()),
        (
            "application/json",
            b'{"error":{},"error":{"code":"FORBIDDEN","message":"duplicate","correlation_id":"moderation.42"}}',
        ),
        (
            "application/json",
            b'{"error":{"code":"FORBIDDEN","code":"UNAVAILABLE","message":"duplicate","correlation_id":"moderation.42"}}',
        ),
        (
            "application/json",
            b'{"error":{"code":"FORBIDDEN","correlation_id":"moderation.42"}}',
        ),
        (
            "application/json",
            b'{"error":{"code":"FORBIDDEN","message":"extra","correlation_id":"moderation.42","private":"raw"}}',
        ),
        (
            "application/json",
            json.dumps({**error_body("UNAVAILABLE"), "extra": True}).encode(),
        ),
        (
            "application/json",
            json.dumps(
                {"error": {**error_body("UNAVAILABLE")["error"], "message": ""}}
            ).encode(),
        ),
        (
            "application/json",
            json.dumps(
                {"error": {**error_body("UNAVAILABLE")["error"], "message": 42}}
            ).encode(),
        ),
        (
            "application/json",
            json.dumps(error_body("UNAVAILABLE", "unsafe trace")).encode(),
        ),
        ("application/json", json.dumps(error_body("UNAVAILABLE", 42)).encode()),
        (
            "application/json",
            json.dumps(error_body("UNAVAILABLE", "mismatched")).encode(),
        ),
        ("application/json", json.dumps(error_body("INVALID_RESPONSE")).encode()),
        ("application/json", json.dumps(error_body("")).encode()),
        ("application/json", json.dumps(error_body("UNKNOWN_CODE")).encode()),
    ],
)
async def test_malformed_error_envelopes(
    status: int, content_type: str, body: bytes
) -> None:
    response = httpx.Response(
        status,
        content=body,
        headers={"Content-Type": content_type, TRACE_HEADER: TRACE},
    )
    async with client_for(lambda _: response) as client:
        with pytest.raises(GatewayContractError) as caught:
            await client.list_queue(ACTOR, correlation_id="request-trace")
    assert_error(caught.value, Code.INVALID_RESPONSE)


@pytest.mark.parametrize("headers", [{}, {TRACE_HEADER: "unsafe trace"}])
async def test_invalid_response_uses_request_trace_when_header_is_unusable(
    headers: dict[str, str],
) -> None:
    response = httpx.Response(
        503, json=error_body("FORBIDDEN", "untrusted-body-trace"), headers=headers
    )
    async with client_for(lambda _: response) as client:
        with pytest.raises(GatewayContractError) as caught:
            await client.list_queue(ACTOR, correlation_id=TRACE)
    assert_error(caught.value, Code.INVALID_RESPONSE)


@pytest.mark.parametrize(
    ("media_type", "body"),
    [
        ("text/plain", b'{"entries":[]}'),
        ("application/json", b'{"entries":[],"entries":[]}'),
        ("application/json", b'{"entries":NaN}'),
        ("application/json", b"[]"),
    ],
)
async def test_success_response_requires_strict_json(
    media_type: str, body: bytes
) -> None:
    response = httpx.Response(200, content=body, headers={"Content-Type": media_type})
    async with client_for(lambda _: response) as client:
        with pytest.raises(GatewayContractError) as caught:
            await client.list_queue(ACTOR, correlation_id=TRACE)
    assert_error(caught.value, Code.INVALID_RESPONSE)


@pytest.mark.parametrize(
    ("path", "value"),
    [
        (("unexpected",), True),
        (("entries", 0, "unexpected"), True),
        (("entries", 0, "listing_is_restricted"), 0),
        (("entries", 0, "submission", "unexpected"), True),
        (("entries", 0, "submission", "status"), "APPROVED"),
        (("entries", 0, "submission", "is_public"), True),
        (("entries", 0, "submission", "is_public"), 0),
        (("entries", 0, "submission", "content_version"), True),
        (("entries", 0, "submission", "content_version"), "2"),
        (("entries", 0, "submission", "content_version"), 2.0),
        (("entries", 0, "submission", "submission_id"), str(SUBMISSION).upper()),
        (("entries", 0, "submission", "submission_id"), SUBMISSION.hex),
        (("entries", 0, "submission", "submitted_at"), "2026-12-15T11:00:00+01:00"),
        (("entries", 0, "submission", "submitted_at"), "2026-12-15T10:00:00"),
        (("entries", 0, "submission", "submitted_at"), "2026-12-15"),
        (("entries", 0, "submission", "content", "price", "amount"), 12.5),
        (("entries", 0, "submission", "content", "price", "amount"), 12),
        (("entries", 0, "submission", "content", "price", "amount"), "12,50"),
        (("entries", 0, "submission", "content", "price", "amount"), "1e2"),
        (("entries", 0, "submission", "content", "location", "latitude"), "52.3"),
        (("entries", 0, "submission", "content", "location", "longitude"), "35.3"),
        (("entries", 0, "submission", "content", "location", "coordinates"), {}),
        (
            (
                "entries",
                0,
                "submission",
                "content",
                "contact_preferences",
                "share_phone",
            ),
            1,
        ),
    ],
)
async def test_invalid_queue_response(
    path: tuple[str | int, ...], value: object
) -> None:
    body = queue_body()
    set_field(body, path, value)
    async with client_for(lambda _: httpx.Response(200, json=body)) as client:
        with pytest.raises(GatewayContractError) as caught:
            await client.list_queue(ACTOR, correlation_id=TRACE)
    assert_error(caught.value, Code.INVALID_RESPONSE)


def set_field(body: dict[str, Any], path: tuple[str | int, ...], value: object) -> None:
    parent: Any = body
    for part in path[:-1]:
        parent = parent[part]
    parent[path[-1]] = value


@pytest.mark.parametrize(
    ("path", "value"),
    [
        (("extra",), True),
        (("listing", "extra"), True),
        (("decision", "internal_note"), NOTE),
        (("listing", "owner_user_id"), str(MODERATOR)),
        (("listing", "approved_content_version"), 1),
        (("listing", "is_restricted"), True),
        (("listing", "active_submission_id"), str(SUBMISSION)),
        (("listing", "status"), "REJECTED"),
        (("decision", "outcome"), "REJECTED"),
        (("decision", "submission_id"), str(LISTING)),
        (("decision", "moderator_user_id"), str(OWNER)),
        (("decision", "content_version"), 1),
        (("decision", "reason_text"), REASON),
        (("decision", "decided_at"), "2026-12-15T11:00:00+01:00"),
    ],
)
async def test_invalid_decision_response(path: tuple[str, ...], value: object) -> None:
    body = decision_body()
    set_field(body, path, value)
    async with client_for(lambda _: httpx.Response(200, json=body)) as client:
        with pytest.raises(GatewayContractError) as caught:
            await decide(client, "approve")
    assert_error(caught.value, Code.INVALID_RESPONSE)


@pytest.mark.parametrize("command", ["approve", "reject"])
@pytest.mark.parametrize(
    "failure", [httpx.ReadTimeout, httpx.RemoteProtocolError, httpx.ConnectError, None]
)
async def test_failures_are_sanitized_and_never_replayed(
    command: str,
    failure: type[httpx.RequestError] | None,
    caplog: pytest.LogCaptureFixture,
) -> None:
    attempts = []
    raw_response = f"private-response-body {NOTE} {SETTINGS.service_token}"

    def respond(request: httpx.Request) -> httpx.Response:
        attempts.append(request)
        if failure is not None:
            raise failure(raw_response, request=request)
        return httpx.Response(503, text=raw_response, headers={TRACE_HEADER: TRACE})

    outer = bind_correlation_id("outer-trace")
    try:
        async with client_for(respond) as client:
            with pytest.raises(GatewayContractError) as caught:
                await decide(client, command)
        assert active_correlation_id() == "outer-trace"
    finally:
        reset_correlation_id(outer)
    assert len(attempts) == 1
    code = Code.UNAVAILABLE if failure else Code.INVALID_RESPONSE
    assert_error(caught.value, code)
    assert f"operation={command}_submission error_code={code.value}" in caplog.text
    for private in (
        NOTE,
        SETTINGS.service_token,
        attempts[0].content.decode(),
        raw_response,
    ):
        assert private not in str(caught.value)
        assert private not in repr(caught.value)
        assert private not in caplog.text


@pytest.mark.parametrize("command", ["approve", "reject"])
@pytest.mark.parametrize("failure", ["transport", "malformed", "contradictory"])
async def test_moderation_interaction_refreshes_queue_after_uncertain_decision(
    command: str, failure: str
) -> None:
    attempts = []

    def respond(request: httpx.Request) -> httpx.Response:
        attempts.append(request)
        if failure == "transport":
            raise httpx.ReadTimeout("result may have committed", request=request)
        if failure == "malformed":
            return httpx.Response(503, json={"error": {}})
        return httpx.Response(500, json=error_body("FORBIDDEN"))

    async with client_for(respond) as client:
        view = await decide(ListingModerationInteractionService(client), command)
    assert len(attempts) == 1
    assert isinstance(view, nav.ModerationView)
    assert (
        view.message
        == "Не удалось подтвердить исход решения. Обновите очередь модерации."
    )
    assert view.options == (
        nav.ModerationAction.REFRESH_QUEUE,
        nav.ModerationAction.BACK_TO_MAIN_MENU,
    )
    assert view.error_code is (
        Code.UNAVAILABLE if failure == "transport" else Code.INVALID_RESPONSE
    )


@pytest.fixture(scope="module")
def marketplace_moderation() -> dict[str, Any]:
    # Reuse the Marketplace HTTP suite's in-memory scenario and deterministic seed data.
    tests = Path(__file__).parents[3] / "marketplace/tests/http"
    return run_path(str(tests / "test_moderation_http.py"))


class RecordingMarketplaceTransport(httpx.AsyncBaseTransport):
    """Record exchanges with the Marketplace test client's in-process ASGI app."""

    def __init__(self, upstream: httpx.AsyncClient) -> None:
        self.upstream = upstream
        self.exchanges: list[tuple[httpx.Request, httpx.Response]] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        response = await self.upstream.send(request, stream=True)
        self.exchanges.append((request, response))
        return response

    async def aclose(self) -> None:
        await self.upstream.aclose()


async def test_marketplace_fifo_queue_and_private_location_projection(
    marketplace_moderation: dict[str, Any],
) -> None:
    fixtures = marketplace_moderation
    scenario = fixtures["Scenario"]()
    transport = RecordingMarketplaceTransport(scenario.client())
    settings = replace(SETTINGS, service_token=fixtures["TOKEN"])
    actor = Actor(fixtures["MODERATOR"], "moderator")
    async with HttpListingModerationGatewayClient(
        settings, transport=transport
    ) as client:
        assert await client.list_queue(actor, correlation_id="-") == ()
        expected_ids = fixtures["seed_queue"](scenario)
        service = ListingModerationInteractionService(client)
        view = await service.open_queue(actor, correlation_id=TRACE)

    assert view.screen is nav.ModerationScreen.QUEUE
    assert [
        str(entry.submission.submission_id) for entry in view.entries
    ] == expected_ids
    assert [entry.listing_is_restricted for entry in view.entries] == [
        True,
        False,
        False,
    ]
    for entry in view.entries:
        assert dto.is_pending_queue_entry(entry)
        content = entry.submission.content
        assert content.price.amount == PRICE
        assert content.location.city_id == fixtures["CITY"].value
        assert content.location.has_coordinates is True
    assert [
        (request.headers[TRACE_HEADER], response.headers[TRACE_HEADER])
        for request, response in transport.exchanges
    ] == [("-", "-"), (TRACE, TRACE)]
    response = transport.exchanges[-1][1]
    wire_entries = response.json()["entries"]
    for entry in wire_entries:
        assert entry["submission"]["content"]["location"] == {
            "city_id": str(fixtures["CITY"].value),
            "has_coordinates": True,
        }
    for private in (
        fixtures["LATITUDE"],
        fixtures["LONGITUDE"],
        fixtures["PHONE"],
        fixtures["EMAIL"],
    ):
        assert private not in response.text


@pytest.mark.parametrize(
    ("command", "restricted"),
    [("approve", False), ("approve", True), ("reject", False)],
)
async def test_marketplace_decision_private_note_and_conflict(
    command: str,
    restricted: bool,
    marketplace_moderation: dict[str, Any],
    caplog: pytest.LogCaptureFixture,
) -> None:
    fixtures = marketplace_moderation
    scenario = fixtures["Scenario"]()
    fixtures["seed_command_listing"](
        scenario, "restricted" if restricted else "pending"
    )
    transport = RecordingMarketplaceTransport(scenario.client())
    settings = replace(SETTINGS, service_token=fixtures["TOKEN"])
    actor = Actor(fixtures["MODERATOR"])
    submission_id = fixtures["SUBMISSION"].value

    async with HttpListingModerationGatewayClient(
        settings, transport=transport
    ) as client:
        service = ListingModerationInteractionService(client)
        if command == "approve":
            view = await service.approve_submission(
                actor, Approve(submission_id, NOTE), correlation_id=TRACE
            )
        else:
            view = await service.reject_submission(
                actor,
                Reject(submission_id, Reason.OTHER, REASON, NOTE),
                correlation_id=TRACE,
            )
        with pytest.raises(GatewayContractError) as caught:
            await client.approve_submission(
                actor, Approve(submission_id, NOTE), correlation_id="-"
            )
    assert_error(caught.value, Code.CONFLICT, "-")
    assert view.screen is nav.ModerationScreen.DECISION_RESULT
    result = view.decision_result
    assert result is not None
    approved = command == "approve"
    assert result.decision.outcome is (
        Outcome.APPROVED if approved else Outcome.REJECTED
    )
    assert result.listing.is_active is approved
    assert result.listing.is_restricted is restricted
    assert result.listing.is_public_eligible is (approved and not restricted)
    assert result.decision.reason_code is (None if approved else Reason.OTHER)
    assert result.decision.reason_text == (None if approved else REASON)
    (decision,) = scenario.store.decisions
    assert decision.internal_note == NOTE
    assert decision.decision_id.value == result.decision.decision_id
    assert decision.reason_text == result.decision.reason_text
    assert len(scenario.store.events) == 1
    assert [
        (response.status_code, response.headers[TRACE_HEADER])
        for _, response in transport.exchanges
    ] == [(200, TRACE), (409, "-")]
    assert "operation=approve_submission error_code=CONFLICT" in caplog.text
    for private in (NOTE, "internal_note", settings.service_token):
        assert private not in caplog.text
        assert all(private not in response.text for _, response in transport.exchanges)


@pytest.mark.parametrize("command", ["approve", "reject"])
@pytest.mark.parametrize(
    ("case", "status", "code"),
    [
        ("stale", 409, Code.CONFLICT),
        ("non-moderator", 403, Code.FORBIDDEN),
        ("self-moderation", 403, Code.FORBIDDEN),
        ("missing", 404, Code.NOT_FOUND),
        ("unregistered", 404, Code.UNREGISTERED),
    ],
)
async def test_marketplace_denies_ineligible_decisions(
    command: str,
    case: str,
    status: int,
    code: Code,
    marketplace_moderation: dict[str, Any],
) -> None:
    fixtures = marketplace_moderation
    scenario = fixtures["Scenario"](supermoderator=case == "self-moderation")
    fixtures["seed_command_listing"](
        scenario, "stale" if case == "stale" else "pending"
    )
    transport = RecordingMarketplaceTransport(scenario.client())
    settings = replace(SETTINGS, service_token=fixtures["TOKEN"])
    actor = Actor(
        fixtures[
            {
                "non-moderator": "OTHER",
                "self-moderation": "OWNER",
                "unregistered": "UNKNOWN",
            }.get(case, "MODERATOR")
        ]
    )
    submission_id = uuid4() if case == "missing" else fixtures["SUBMISSION"].value
    async with HttpListingModerationGatewayClient(
        settings, transport=transport
    ) as client:
        with pytest.raises(GatewayContractError) as caught:
            if command == "approve":
                await client.approve_submission(
                    actor, Approve(submission_id), correlation_id="-"
                )
            else:
                await client.reject_submission(
                    actor,
                    Reject(submission_id, Reason.OTHER, REASON),
                    correlation_id="-",
                )
    assert_error(caught.value, code, "-")
    (exchange,) = transport.exchanges
    request, response = exchange
    assert response.status_code == status
    assert request.headers[TRACE_HEADER] == response.headers[TRACE_HEADER] == "-"
    assert response.json()["error"]["correlation_id"] == "-"
    assert scenario.store.decisions == scenario.store.events == []
