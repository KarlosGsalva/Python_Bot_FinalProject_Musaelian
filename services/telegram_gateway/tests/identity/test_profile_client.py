"""Gateway consumer contract for the authenticated Identity v1 profile routes."""

import json
from collections.abc import Callable
from dataclasses import replace
from uuid import UUID

import httpx
import pytest

from telegram_gateway.identity.application.profile import ProfileInteractionService
from telegram_gateway.identity.contract import GatewayContractError
from telegram_gateway.identity.contract import GatewayContractErrorCode as Code
from telegram_gateway.identity.contract import GatewayRegistrationState as State
from telegram_gateway.identity.contract import GatewayTelegramActor as Actor
from telegram_gateway.identity.domain.profile_navigation import (
    ProfileAction,
    ProfileScreen,
)
from telegram_gateway.identity.infrastructure.parsing import parse_profile
from telegram_gateway.identity.infrastructure.profile_client import (
    HttpProfileGatewayClient,
)
from telegram_gateway.identity.infrastructure.settings import MarketplaceClientSettings
from telegram_gateway.identity.profile_contract import (
    GATEWAY_UNSET,
    GatewayDirectContactDisclosure,
    GatewayProfile,
)
from telegram_gateway.identity.profile_contract import (
    GatewayDisclosureAction as Action,
)
from telegram_gateway.identity.profile_contract import (
    GatewayDisclosureRequest as Disclosure,
)
from telegram_gateway.identity.profile_contract import (
    GatewayLegalRecordsUpdateRequest as Legal,
)
from telegram_gateway.identity.profile_contract import (
    GatewayProfileUpdateRequest as Edit,
)

pytestmark = pytest.mark.anyio
SETTINGS = MarketplaceClientSettings("https://internal.test:8000/", "mock-token", 2.5)
ME = f"{SETTINGS.base_url}/api/v1/identity/me"
TRACE = "Profile_42.a-b"
ACTOR = Actor(42, "@user_42")
PHONE = "+12025550123"
EMAIL = "Ada@example.test"
NAME = "Private Name"
USER_ID = UUID("a1b2c3d4-1234-4abc-9012-abcdef123456")
TERMS = "accepted_terms_version"
PRIVACY = "acknowledged_privacy_notice_version"
RECORD = "direct_contact_disclosure"
PROFILE = GatewayProfile(
    USER_ID,
    NAME,
    "snapshot",
    PHONE,
    EMAIL,
    accepted_terms_version="t1",
    acknowledged_privacy_notice_version="p1",
)
WIRE: dict[str, object] = {
    "user_id": str(USER_ID),
    "display_name": NAME,
    "telegram_username": "snapshot",
    "phone": PHONE,
    "email": EMAIL,
    "registration_state": "REGISTERED_CURRENT",
    TERMS: "t1",
    PRIVACY: "p1",
    RECORD: None,
}


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def make_client(
    handler: Callable[[httpx.Request], httpx.Response],
) -> HttpProfileGatewayClient:
    return HttpProfileGatewayClient(SETTINGS, transport=httpx.MockTransport(handler))


async def test_profile_wire_contract() -> None:
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json=WIRE)

    async with make_client(respond) as client:
        assert await client.get_profile(ACTOR, correlation_id=TRACE) == PROFILE
        edit = Edit(" New ", phone="+1 (202) 555-0123")
        assert await client.update_profile(ACTOR, edit, correlation_id=TRACE) == PROFILE
        assert (
            await client.update_profile(ACTOR, Edit(email=None), correlation_id=TRACE)
            == PROFILE
        )
        for legal in (Legal("t2"), Legal(acknowledged_privacy_notice_version=None)):
            assert (
                await client.update_legal_records(ACTOR, legal, correlation_id=TRACE)
                == PROFILE
            )
        for action in (Action.GRANTED, Action.WITHDRAWN):
            result = await client.record_direct_contact_disclosure(
                ACTOR, Disclosure(action, "d1"), correlation_id=TRACE
            )
            assert result == PROFILE

    assert_wire_requests(requests)


def assert_wire_requests(requests: list[httpx.Request]) -> None:
    expected = [
        ("GET", "", None),
        ("PATCH", "/profile", {"display_name": "New", "phone": PHONE}),
        ("PATCH", "/profile", {"email": None}),
        ("PUT", "/legal-records", {TERMS: "t2"}),
        ("PUT", "/legal-records", {PRIVACY: None}),
        ("POST", "/direct-contact-disclosure", {"action": "GRANTED", "version": "d1"}),
        (
            "POST",
            "/direct-contact-disclosure",
            {"action": "WITHDRAWN", "version": "d1"},
        ),
    ]
    for request, (method, suffix, payload) in zip(requests, expected, strict=True):
        assert request.method == method and request.url == ME + suffix
        assert request.headers["Authorization"] == f"Bearer {SETTINGS.service_token}"
        assert request.headers["Accept"] == "application/json"
        assert request.headers["X-Actor-Telegram-User-Id"] == "42"
        assert request.headers["X-Actor-Telegram-Username"] == "user_42"
        assert request.headers["X-Correlation-Id"] == TRACE
        assert request.extensions["timeout"] == dict.fromkeys(
            ("connect", "read", "write", "pool"), 2.5
        )
        if payload is None:
            assert request.content == b""
        else:
            assert request.headers["Content-Type"] == "application/json"
            assert json.loads(request.content) == payload


@pytest.mark.parametrize("trace", [None, "", "unsafe id", "line\n", "a" * 65, "é"])
async def test_generated_trace_and_normalized_profile(trace: str | None) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        assert UUID(request.headers["X-Correlation-Id"]).version == 4
        assert "X-Actor-Telegram-Username" not in request.headers
        body = WIRE | {
            "user_id": USER_ID.hex,
            "telegram_username": None,
            "phone": "+1 (202) 555-0123",
            "email": " Ada@Example.TEST ",
            TERMS: None,
            PRIVACY: None,
            "registration_state": "REGISTERED_REQUIRES_LEGAL_RECORDS",
        }
        return httpx.Response(200, json=body)

    async with make_client(respond) as client:
        result = await client.get_profile(Actor(42), correlation_id=trace)
    assert result == GatewayProfile(
        USER_ID, NAME, None, PHONE, EMAIL, State.REGISTERED_REQUIRES_LEGAL_RECORDS
    )


async def test_service_round_trip() -> None:
    snapshot = WIRE.copy()

    def respond(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            snapshot[RECORD] = json.loads(request.content)
        elif request.method != "GET":
            snapshot.update(json.loads(request.content))
        snapshot["registration_state"] = (
            "REGISTERED_CURRENT"
            if snapshot[TERMS] and snapshot[PRIVACY]
            else "REGISTERED_REQUIRES_LEGAL_RECORDS"
        )
        return httpx.Response(200, json=snapshot)

    async with make_client(respond) as client:
        service = ProfileInteractionService(client, required_disclosure_version="d1")
        assert (await service.open_profile(ACTOR)).profile == PROFILE
        edited = await service.update_display_name(ACTOR, " New ")
        assert edited.profile == replace(PROFILE, display_name="New")
        await service.update_email(ACTOR, None)
        cleared = await service.update_phone(ACTOR, None)
        assert cleared.profile == replace(
            PROFILE, display_name="New", phone=None, email=None
        )
        await check_legal_renewal(service)
        await check_disclosure_opt_out(service)


async def check_legal_renewal(service: ProfileInteractionService) -> None:
    withdrawn = await service.withdraw_legal_records(ACTOR, withdraw_terms=True)
    assert withdrawn.screen is ProfileScreen.LEGAL_RENEWAL_REQUIRED
    assert (
        withdrawn.profile
        and withdrawn.profile.acknowledged_privacy_notice_version == "p1"
    )
    assert withdrawn.profile.accepted_terms_version is None
    renewed = await service.renew_legal_records(
        ACTOR, accepted_terms_version="t2", acknowledged_privacy_notice_version="p2"
    )
    assert renewed.can_continue_marketplace
    assert renewed.profile and renewed.profile.accepted_terms_version == "t2"


async def check_disclosure_opt_out(service: ProfileInteractionService) -> None:
    for grant, action in [(True, Action.GRANTED), (False, Action.WITHDRAWN)]:
        view = await service.set_direct_contact_disclosure(ACTOR, grant=grant)
        assert view.profile and view.can_continue_marketplace
        assert view.profile.direct_contact_disclosure == GatewayDirectContactDisclosure(
            action, "d1"
        )
    final = await service.open_profile(ACTOR)
    assert final.can_continue_marketplace
    assert ProfileAction.GRANT_DIRECT_CONTACT_DISCLOSURE in {
        o.action for o in final.options
    }


async def check_failure(
    response: httpx.Response, expected: Code, trace: str = TRACE
) -> None:
    calls: list[httpx.URL] = []

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append(request.url)
        return response

    async with make_client(respond) as client:
        with pytest.raises(GatewayContractError) as caught:
            await client.get_profile(ACTOR, correlation_id=TRACE)
    assert calls == [httpx.URL(ME)]
    assert caught.value.code is expected
    assert caught.value.correlation_id == trace
    assert caught.value.__context__ is None


@pytest.mark.parametrize(
    "changes",
    [
        {"extra": 1},
        {"user_id": 1},
        {"user_id": "invalid"},
        {"user_id": "{" + str(USER_ID) + "}"},
        {"user_id": str(USER_ID).upper()},
        {"display_name": None},
        {"display_name": " "},
        {"display_name": "x" * 101},
        {"display_name": "line\nbreak"},
        {"telegram_username": 42},
        {"telegram_username": ""},
        {"telegram_username": "@alias"},
        {"telegram_username": "a b"},
        {"registration_state": "UNREGISTERED"},
        {"registration_state": "UNKNOWN"},
        {"registration_state": []},
        {"phone": 1234567},
        {"phone": "+01234567"},
        {"email": False},
        {"email": "private@"},
        {TERMS: " "},
        {PRIVACY: "p\u20281"},
        {PRIVACY: 1},
        {RECORD: []},
        {RECORD: {"action": "GRANTED"}},
        {RECORD: {"action": "GRANTED", "version": "d1", "extra": 1}},
        {RECORD: {"action": "UNKNOWN", "version": "d1"}},
        {RECORD: {"action": "WITHDRAWN", "version": None}},
        {RECORD: {"action": "GRANTED", "version": " "}},
        {RECORD: {"action": "GRANTED", "version": "d1\r"}},
    ],
)
async def test_invalid_profile(changes: dict[str, object]) -> None:
    await check_failure(httpx.Response(200, json=WIRE | changes), Code.INVALID_RESPONSE)


@pytest.mark.parametrize("key", list(WIRE))
async def test_missing_field(key: str) -> None:
    body = WIRE.copy()
    del body[key]
    await check_failure(httpx.Response(200, json=body), Code.INVALID_RESPONSE)


@pytest.mark.parametrize(
    "content",
    [
        "not json",
        "[]",
        '{"email":null,' + json.dumps(WIRE)[1:],
        json.dumps(WIRE | {"display_name": "bad\ud800"}),
        json.dumps(WIRE | {RECORD: {"action": "GRANTED", "version": "d1"}}).replace(
            '"action":', '"action":"WITHDRAWN","action":'
        ),
    ],
)
async def test_invalid_json_contract(content: str) -> None:
    response = httpx.Response(
        200, content=content, headers={"Content-Type": "application/json"}
    )
    await check_failure(response, Code.INVALID_RESPONSE)


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(200, text=json.dumps(WIRE)),
        httpx.Response(201, json=WIRE),
        httpx.Response(302, headers={"Location": "https://other.test/"}),
        httpx.Response(307, headers={"Location": "https://other.test:bad"}),
    ],
)
async def test_unexpected_content_status_or_redirect(response: httpx.Response) -> None:
    await check_failure(response, Code.INVALID_RESPONSE)


@pytest.mark.parametrize(
    ("status", "code"),
    [
        (400, Code.VALIDATION_ERROR),
        (401, Code.UNAUTHORIZED_SERVICE),
        (403, Code.FORBIDDEN),
        (404, Code.UNREGISTERED),
        (409, Code.CONFLICT),
        (422, Code.VALIDATION_ERROR),
        (429, Code.RATE_LIMITED),
        (500, Code.UNAVAILABLE),
        (503, Code.UNAVAILABLE),
    ],
)
async def test_status_fallback(status: int, code: Code) -> None:
    await check_failure(httpx.Response(status, text="private"), code)


@pytest.mark.parametrize("code", [Code.ACTOR_MISMATCH, Code.LEGAL_RECORDS_REQUIRED])
async def test_error_envelope(code: Code) -> None:
    body = {"error": {"code": code.value, "message": NAME, "correlation_id": "server"}}
    await check_failure(httpx.Response(403, json=body), code, "server")
    response = httpx.Response(403, json=body, headers={"X-Correlation-Id": "header"})
    await check_failure(response, code, "header")


async def test_invalid_local_inputs_never_reach_transport() -> None:
    def unexpected(request: httpx.Request) -> httpx.Response:
        pytest.fail("Unexpected HTTP request")

    actor = Actor(42)
    edit = Edit(phone=PHONE)
    legal = Legal("t1")
    disclosure = Disclosure(Action.GRANTED, "d1")
    object.__setattr__(actor, "telegram_user_id", True)
    object.__setattr__(edit, "phone", " " + PHONE)
    object.__setattr__(legal, TERMS, GATEWAY_UNSET)
    object.__setattr__(disclosure, "action", "GRANTED")
    async with make_client(unexpected) as client:
        with pytest.raises(GatewayContractError) as caught:
            await client.get_profile(actor, correlation_id=TRACE)
        assert caught.value.code is Code.ACTOR_MISMATCH
        assert caught.value.correlation_id == TRACE
        for send in (
            lambda: client.update_profile(ACTOR, edit, correlation_id=TRACE),
            lambda: client.update_legal_records(ACTOR, legal, correlation_id=TRACE),
            lambda: client.record_direct_contact_disclosure(
                ACTOR, disclosure, correlation_id=TRACE
            ),
        ):
            with pytest.raises(GatewayContractError) as caught:
                await send()
            assert caught.value.code is Code.VALIDATION_ERROR
            assert caught.value.correlation_id == TRACE


async def test_sanitized_client_failures(caplog: pytest.LogCaptureFixture) -> None:
    private = [NAME, PHONE, EMAIL, "raw body"]
    private.extend([SETTINGS.service_token, SETTINGS.base_url])
    diagnostics = " ".join(private)

    def respond(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            raise httpx.ReadTimeout(diagnostics)
        return httpx.Response(200, json=WIRE | {"extra": diagnostics})

    async with make_client(respond) as client:
        with pytest.raises(GatewayContractError) as timeout:
            await client.get_profile(ACTOR, correlation_id=TRACE)
        assert timeout.value.code is Code.UNAVAILABLE
        assert timeout.value.correlation_id == TRACE
        assert timeout.value.__context__ is None
        with pytest.raises(GatewayContractError) as encoding:
            await client.update_profile(ACTOR, Edit(NAME + "\ud800", PHONE, EMAIL))
        assert encoding.value.code is Code.VALIDATION_ERROR
        assert encoding.value.__context__ is None
        with pytest.raises(GatewayContractError):
            await client.update_legal_records(ACTOR, Legal("t1"))
        with pytest.raises(GatewayContractError):
            await client.record_direct_contact_disclosure(
                ACTOR, Disclosure(Action.GRANTED, "d1")
            )

    assert_safe_logs(caplog, private)


def assert_safe_logs(caplog: pytest.LogCaptureFixture, private: list[str]) -> None:
    logs = [r for r in caplog.records if r.name == "telegram_gateway.identity.client"]
    assert [r.getMessage() for r in logs] == [
        "operation=get_profile error_code=UNAVAILABLE failure_type=ReadTimeout",
        "operation=update_profile error_code=VALIDATION_ERROR failure_type=UnicodeEncodeError",
        "operation=update_legal_records error_code=INVALID_RESPONSE",
        "operation=record_direct_contact_disclosure error_code=INVALID_RESPONSE",
    ]
    for record in logs:
        assert record.exc_info is None
        assert all(value not in repr(vars(record)) for value in private)


async def test_client_lifecycle() -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=WIRE)

    async with make_client(respond) as managed:
        assert await managed.get_profile(ACTOR) == PROFILE
    explicit = make_client(respond)
    try:
        assert await explicit.get_profile(ACTOR) == PROFILE
    finally:
        await explicit.aclose()
    for client in (managed, explicit):
        with pytest.raises(RuntimeError, match="closed"):
            await client.get_profile(ACTOR)


def test_profile_requires_wire_state_string() -> None:
    with pytest.raises(ValueError):
        parse_profile(WIRE | {"registration_state": State.REGISTERED_CURRENT})
